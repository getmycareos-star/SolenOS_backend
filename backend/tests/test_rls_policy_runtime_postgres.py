"""Real PostgreSQL RLS behavior tests under a non-owner, non-BYPASSRLS role.

This creates a disposable synthetic table and role. It does not certify the
production database role or imply that every SolenOS tenant table has RLS.
"""
import os
import uuid

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import DBAPIError


POSTGRES_URL = os.getenv("TEST_POSTGRES_URL") or os.getenv("DATABASE_URL")
pytestmark = pytest.mark.skipif(
    not POSTGRES_URL or not POSTGRES_URL.startswith(("postgresql://", "postgresql+")),
    reason="A PostgreSQL test database is required for RLS behavior verification",
)
if POSTGRES_URL and make_url(POSTGRES_URL).host not in {"localhost", "127.0.0.1", "::1"}:
    raise RuntimeError("RLS integration tests refuse non-local PostgreSQL hosts to prevent production writes.")


def test_forced_rls_blocks_cross_person_reads_and_mutations_under_non_owner_role():
    suffix = uuid.uuid4().hex[:12]
    table = f"solenos_rls_probe_{suffix}"
    role = f"solenos_rls_probe_role_{suffix}"
    engine = create_engine(POSTGRES_URL, pool_pre_ping=True)

    try:
        with engine.begin() as connection:
            connection.execute(text(f'CREATE ROLE "{role}" NOLOGIN NOSUPERUSER NOBYPASSRLS'))
            connection.execute(text(
                f'CREATE TABLE public."{table}" ('
                "id text PRIMARY KEY, person_id text NOT NULL, "
                "caregiver_id text NOT NULL, payload text NOT NULL)"
            ))
            connection.execute(text(
                f'INSERT INTO public."{table}" (id, person_id, caregiver_id, payload) VALUES '
                "('owner-row', 'person-a', 'caregiver-a', 'A'), "
                "('other-row', 'person-b', 'caregiver-b', 'B')"
            ))
            connection.execute(text(f'ALTER TABLE public."{table}" ENABLE ROW LEVEL SECURITY'))
            connection.execute(text(f'ALTER TABLE public."{table}" FORCE ROW LEVEL SECURITY'))
            connection.execute(text(f"""
                CREATE POLICY "{table}_scope" ON public."{table}"
                TO "{role}"
                USING (
                    person_id = NULLIF(current_setting('app.current_person_id', true), '')
                    AND caregiver_id = NULLIF(current_setting('app.current_caregiver_id', true), '')
                )
                WITH CHECK (
                    person_id = NULLIF(current_setting('app.current_person_id', true), '')
                    AND caregiver_id = NULLIF(current_setting('app.current_caregiver_id', true), '')
                )
            """))
            connection.execute(text(
                f'GRANT SELECT, INSERT, UPDATE, DELETE ON public."{table}" TO "{role}"'
            ))

        with engine.begin() as connection:
            connection.execute(text(f'SET LOCAL ROLE "{role}"'))
            role_flags = connection.execute(text("""
                SELECT rolbypassrls, rolsuper
                FROM pg_roles WHERE rolname = :role
            """), {"role": role}).one()
            assert role_flags.rolbypassrls is False
            assert role_flags.rolsuper is False

            connection.execute(text(
                "SELECT set_config('app.current_person_id', 'person-a', true), "
                "set_config('app.current_caregiver_id', 'caregiver-a', true)"
            ))
            visible = connection.execute(
                text(f'SELECT id, payload FROM public."{table}" ORDER BY id')
            ).all()
            assert [(row.id, row.payload) for row in visible] == [("owner-row", "A")]

            # A cross-person UPDATE/DELETE is filtered by USING and cannot
            # mutate the other care space even when the caller knows its ID.
            updated = connection.execute(
                text(f'UPDATE public."{table}" SET payload = \'tampered\' WHERE id = \'other-row\'')
            )
            deleted = connection.execute(
                text(f'DELETE FROM public."{table}" WHERE id = \'other-row\'')
            )
            assert updated.rowcount == 0
            assert deleted.rowcount == 0

            with pytest.raises(DBAPIError):
                with connection.begin_nested():
                    connection.execute(text(
                        f'INSERT INTO public."{table}" '
                        "(id, person_id, caregiver_id, payload) "
                        "VALUES ('forged-row', 'person-b', 'caregiver-b', 'forged')"
                    ))

        # Missing transaction-local identity returns no rows and cannot write.
        with engine.begin() as connection:
            connection.execute(text(f'SET LOCAL ROLE "{role}"'))
            assert connection.execute(
                text(f'SELECT id FROM public."{table}"')
            ).all() == []
            with pytest.raises(DBAPIError):
                with connection.begin_nested():
                    connection.execute(text(
                        f'INSERT INTO public."{table}" '
                        "(id, person_id, caregiver_id, payload) "
                        "VALUES ('unscoped-row', 'person-a', 'caregiver-a', 'unscoped')"
                    ))

        with engine.connect() as connection:
            remaining = connection.execute(
                text(f'SELECT id, payload FROM public."{table}" ORDER BY id')
            ).all()
            assert [(row.id, row.payload) for row in remaining] == [("owner-row", "A"), ("other-row", "B")]
    finally:
        with engine.begin() as connection:
            connection.execute(text(f'DROP TABLE IF EXISTS public."{table}" CASCADE'))
            connection.execute(text(f'DROP ROLE IF EXISTS "{role}"'))
        engine.dispose()



def test_upload_capability_ledger_has_forced_rls_and_narrow_transaction_token_lookup():
    engine = create_engine(POSTGRES_URL, pool_pre_ping=True)
    try:
        with engine.connect() as connection:
            posture = connection.execute(text("""
                SELECT relation.relrowsecurity, relation.relforcerowsecurity
                FROM pg_class AS relation
                JOIN pg_namespace AS namespace ON namespace.oid = relation.relnamespace
                WHERE namespace.nspname = 'public'
                  AND relation.relname = 'session_upload_capabilities'
            """)).first()
            assert posture is not None, "upload capability migration did not create its ledger table"
            assert posture.relrowsecurity is True
            assert posture.relforcerowsecurity is True

            policy = connection.execute(text("""
                SELECT qual, with_check
                FROM pg_policies
                WHERE schemaname = 'public'
                  AND tablename = 'session_upload_capabilities'
                  AND policyname = 'session_upload_capabilities_tenant_scope'
            """)).first()
            assert policy is not None, "upload capability ledger RLS policy is missing"
            using = (policy.qual or "").lower()
            check = (policy.with_check or "").lower()
            assert "app.current_person_id" in using
            assert "app.current_caregiver_id" in using
            assert "app.upload_capability_hash" in using
            assert "app.current_person_id" in check
            assert "app.current_caregiver_id" in check
    finally:
        engine.dispose()

def test_workspace_visit_state_has_forced_caregiver_scoped_rls():
    engine = create_engine(POSTGRES_URL, pool_pre_ping=True)
    try:
        with engine.connect() as connection:
            posture = connection.execute(text("""
                SELECT relation.relrowsecurity, relation.relforcerowsecurity
                FROM pg_class AS relation
                JOIN pg_namespace AS namespace ON namespace.oid = relation.relnamespace
                WHERE namespace.nspname = 'public'
                  AND relation.relname = 'caregiver_workspace_visits'
            """)).first()
            assert posture is not None, "workspace visit migration did not create its state table"
            assert posture.relrowsecurity is True
            assert posture.relforcerowsecurity is True

            policy = connection.execute(text("""
                SELECT qual, with_check
                FROM pg_policies
                WHERE schemaname = 'public'
                  AND tablename = 'caregiver_workspace_visits'
                  AND policyname = 'caregiver_workspace_visits_scope_policy'
            """)).first()
            assert policy is not None, "workspace visit caregiver-isolation policy is missing"
            using = (policy.qual or "").lower()
            check = (policy.with_check or "").lower()
            for expression in ("app.current_person_id", "app.current_caregiver_id"):
                assert expression in using
                assert expression in check
    finally:
        engine.dispose()




def test_invalid_bearer_does_not_leave_session_token_in_rls_context():
    """A rejected bearer must not remain as a transaction-local RLS capability."""
    from starlette.requests import Request
    from sqlalchemy.orm import sessionmaker
    from app.core.database import _bind_request_rls_identity

    engine = create_engine(POSTGRES_URL, pool_pre_ping=True)
    factory = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    token = "revoked-or-unknown-" + uuid.uuid4().hex
    request = Request({
        "type": "http",
        "method": "GET",
        "path": "/api/v1/evidence",
        "headers": [(b"authorization", ("Bearer " + token).encode("ascii"))],
        "query_string": b"",
        "server": ("testserver", 80),
        "client": ("127.0.0.1", 12345),
        "scheme": "http",
    })
    try:
        with factory() as db:
            _bind_request_rls_identity(db, request)
            context = db.execute(text("""
                SELECT
                    current_setting('app.current_person_id', true),
                    current_setting('app.current_caregiver_id', true),
                    current_setting('app.current_session_id', true),
                    current_setting('app.current_session_token_hash', true)
            """)).one()
            assert all(value in (None, "") for value in context), (
                "failed session validation left request identity in RLS context"
            )
    finally:
        engine.dispose()


def test_missing_active_membership_never_binds_tenant_rls_identity():
    """Valid bearer/capability parent sessions with revoked membership stay unscoped."""
    import hashlib
    from datetime import datetime, timedelta, timezone
    from starlette.requests import Request
    from sqlalchemy.orm import sessionmaker
    from app.core.database import _bind_request_rls_identity
    from app.models.anonymous_session import AnonymousSession
    from app.models.caregiver_access import CaregiverAccessGrant
    from app.models.care import Caregiver, Person

    engine = create_engine(POSTGRES_URL, pool_pre_ping=True)
    factory = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    suffix = uuid.uuid4().hex
    person_id = "rls-membership-person-" + suffix
    caregiver_id = "rls-membership-caregiver-" + suffix
    session_id = "rls-membership-session-" + suffix
    raw_token = "rls-membership-token-" + suffix
    try:
        with factory() as setup:
            setup.add(Person(id=person_id, name="RLS membership regression"))
            setup.flush()
            setup.add(Caregiver(
                id=caregiver_id,
                person_id=person_id,
                name="RLS membership regression",
                relationship="Family",
            ))
            setup.flush()
            setup.add_all([
                CaregiverAccessGrant(
                    id="rls-membership-grant-" + suffix,
                    person_id=person_id,
                    caregiver_id=caregiver_id,
                    role="family",
                    access_scope="full_record",
                    status="revoked",
                    revoked_at=datetime.now(timezone.utc),
                    permissions=["view_lcr"],
                ),
                AnonymousSession(
                    id=session_id,
                    person_id=person_id,
                    caregiver_id=caregiver_id,
                    token_hash=hashlib.sha256(raw_token.encode("utf-8")).hexdigest(),
                    expires_at=datetime.now(timezone.utc) + timedelta(hours=1),
                ),
            ])
            setup.commit()

        bearer_request = Request({
            "type": "http", "method": "GET", "path": "/api/v1/evidence",
            "headers": [(b"authorization", ("Bearer " + raw_token).encode("ascii"))],
            "query_string": b"", "server": ("testserver", 80),
            "client": ("127.0.0.1", 12345), "scheme": "http",
        })
        upload_request = Request({
            "type": "http", "method": "POST", "path": "/api/v1/documents/upload",
            "headers": [], "query_string": b"",
            "server": ("testserver", 80), "client": ("127.0.0.1", 12345),
            "scheme": "http",
        })
        upload_request.scope["state"] = {
            "authentication_source": "upload_capability",
            "scoped_person_id": person_id,
            "scoped_caregiver_id": caregiver_id,
            "anonymous_session_id": session_id,
        }

        with factory() as db:
            for request in (bearer_request, upload_request):
                _bind_request_rls_identity(db, request)
                context = db.execute(text("""
                    SELECT
                        current_setting('app.current_person_id', true),
                        current_setting('app.current_caregiver_id', true),
                        current_setting('app.current_session_id', true),
                        current_setting('app.current_session_token_hash', true)
                """)).one()
                assert all(value in (None, "") for value in context), (
                    "a session without active caregiver membership received tenant RLS identity"
                )
                assert "scal_person_id" not in db.info
                assert "scal_caregiver_id" not in db.info
                db.rollback()
    finally:
        with factory() as cleanup:
            cleanup.query(AnonymousSession).filter_by(id=session_id).delete(synchronize_session=False)
            cleanup.query(CaregiverAccessGrant).filter_by(
                person_id=person_id, caregiver_id=caregiver_id,
            ).delete(synchronize_session=False)
            cleanup.query(Caregiver).filter_by(id=caregiver_id).delete(synchronize_session=False)
            cleanup.query(Person).filter_by(id=person_id).delete(synchronize_session=False)
            cleanup.commit()
        engine.dispose()


def test_request_transaction_revalidates_membership_after_commit():
    """A revoked caregiver must not regain tenant RLS context on a later transaction."""
    import hashlib
    from datetime import datetime, timedelta, timezone
    from starlette.requests import Request
    from sqlalchemy.orm import sessionmaker
    from app.core.database import _bind_request_rls_identity
    from app.models.anonymous_session import AnonymousSession
    from app.models.caregiver_access import CaregiverAccessGrant
    from app.models.care import Caregiver, Person

    engine = create_engine(POSTGRES_URL, pool_pre_ping=True)
    factory = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    suffix = uuid.uuid4().hex
    person_id = "rls-revalidation-person-" + suffix
    caregiver_id = "rls-revalidation-caregiver-" + suffix
    session_id = "rls-revalidation-session-" + suffix
    raw_token = "rls-revalidation-token-" + suffix
    auth_db = None
    try:
        with factory() as setup:
            setup.add(Person(id=person_id, name="RLS revalidation regression"))
            setup.flush()
            setup.add(Caregiver(
                id=caregiver_id, person_id=person_id,
                name="RLS revalidation regression", relationship="Family",
            ))
            setup.flush()
            setup.add_all([
                CaregiverAccessGrant(
                    id="rls-revalidation-grant-" + suffix,
                    person_id=person_id, caregiver_id=caregiver_id,
                    role="family", access_scope="full_record", status="active",
                    permissions=["view_lcr"],
                ),
                AnonymousSession(
                    id=session_id, person_id=person_id, caregiver_id=caregiver_id,
                    token_hash=hashlib.sha256(raw_token.encode("utf-8")).hexdigest(),
                    expires_at=datetime.now(timezone.utc) + timedelta(hours=1),
                ),
            ])
            setup.commit()

        request = Request({
            "type": "http", "method": "GET", "path": "/api/v1/evidence",
            "headers": [(b"authorization", ("Bearer " + raw_token).encode("ascii"))],
            "query_string": b"", "server": ("testserver", 80),
            "client": ("127.0.0.1", 12345), "scheme": "http",
        })
        auth_db = factory()
        _bind_request_rls_identity(auth_db, request)
        initial = auth_db.execute(text("""
            SELECT
                current_setting('app.current_person_id', true),
                current_setting('app.current_caregiver_id', true),
                current_setting('app.current_session_id', true)
        """)).one()
        assert initial == (person_id, caregiver_id, session_id)
        auth_db.commit()  # End the first request transaction and release its locks.

        with factory() as revoker:
            grant = revoker.query(CaregiverAccessGrant).filter_by(
                person_id=person_id, caregiver_id=caregiver_id,
            ).one()
            grant.status = "revoked"
            grant.revoked_at = datetime.now(timezone.utc)
            revoker.commit()

        # The next transaction triggers the Session after_begin hook. It must
        # revalidate the parent session and active grant before restoring GUCs.
        after_revoke = auth_db.execute(text("""
            SELECT
                current_setting('app.current_person_id', true),
                current_setting('app.current_caregiver_id', true),
                current_setting('app.current_session_id', true)
        """)).one()
        assert all(value in (None, "") for value in after_revoke)
        assert "scal_person_id" not in auth_db.info
        assert "scal_caregiver_id" not in auth_db.info
    finally:
        if auth_db is not None:
            auth_db.close()
        with factory() as cleanup:
            cleanup.query(AnonymousSession).filter_by(id=session_id).delete(synchronize_session=False)
            cleanup.query(CaregiverAccessGrant).filter_by(
                person_id=person_id, caregiver_id=caregiver_id,
            ).delete(synchronize_session=False)
            cleanup.query(Caregiver).filter_by(id=caregiver_id).delete(synchronize_session=False)
            cleanup.query(Person).filter_by(id=person_id).delete(synchronize_session=False)
            cleanup.commit()
        engine.dispose()

def test_worker_transaction_revalidates_membership_before_restoring_rls_identity():
    """A background session cannot restore tenant context after its grant is revoked."""
    from datetime import datetime, timezone
    from sqlalchemy.orm import sessionmaker
    from app.models.caregiver_access import CaregiverAccessGrant
    from app.models.care import Caregiver, Person

    engine = create_engine(POSTGRES_URL, pool_pre_ping=True)
    factory = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    suffix = uuid.uuid4().hex
    person_id = "rls-worker-person-" + suffix
    caregiver_id = "rls-worker-caregiver-" + suffix
    grant_id = "rls-worker-grant-" + suffix
    worker_db = None
    try:
        with factory() as setup:
            setup.add(Person(id=person_id, name="RLS worker revalidation"))
            setup.flush()
            setup.add(Caregiver(
                id=caregiver_id, person_id=person_id,
                name="RLS worker revalidation", relationship="Family",
            ))
            setup.flush()
            setup.add(CaregiverAccessGrant(
                id=grant_id, person_id=person_id, caregiver_id=caregiver_id,
                role="family", access_scope="full_record", status="active",
                permissions=["add_evidence"],
            ))
            setup.commit()

        worker_db = factory()
        worker_db.info["scal_person_id"] = person_id
        worker_db.info["scal_caregiver_id"] = caregiver_id
        initial = worker_db.execute(text("""
            SELECT
                current_setting('app.current_person_id', true),
                current_setting('app.current_caregiver_id', true)
        """)).one()
        assert initial == (person_id, caregiver_id)
        worker_db.commit()

        with factory() as revoker:
            grant = revoker.query(CaregiverAccessGrant).filter_by(id=grant_id).one()
            grant.status = "revoked"
            grant.revoked_at = datetime.now(timezone.utc)
            revoker.commit()

        after_revoke = worker_db.execute(text("""
            SELECT
                current_setting('app.current_person_id', true),
                current_setting('app.current_caregiver_id', true),
                current_setting('app.current_session_id', true)
        """)).one()
        assert all(value in (None, "") for value in after_revoke)
        assert "scal_person_id" not in worker_db.info
        assert "scal_caregiver_id" not in worker_db.info
    finally:
        if worker_db is not None:
            worker_db.close()
        with factory() as cleanup:
            cleanup.query(CaregiverAccessGrant).filter_by(id=grant_id).delete(synchronize_session=False)
            cleanup.query(Caregiver).filter_by(id=caregiver_id).delete(synchronize_session=False)
            cleanup.query(Person).filter_by(id=person_id).delete(synchronize_session=False)
            cleanup.commit()
        engine.dispose()
