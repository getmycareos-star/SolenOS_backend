from types import SimpleNamespace
import pytest
from fastapi import HTTPException
from app.services.scal_authorization import SCAL_PERMISSION_CATALOG, evaluate_caregiver_grant
from app.services.caregiver_permissions import caregiver_has_permission, require_caregiver_permission

def grant(**kw):
    data = dict(status="active", revoked_at=None, access_scope="full_record", role="family",
                can_manage_members=False, permissions=["view_lcr", "view_documents"])
    data.update(kw)
    return SimpleNamespace(**data)

def test_closed_catalog_denies_unknown_permission():
    assert "view_lcr" in SCAL_PERMISSION_CATALOG
    assert not evaluate_caregiver_grant(grant(), "admin_everything").allowed

@pytest.mark.parametrize("g", [None, grant(status="revoked"), grant(revoked_at=object()),
                                grant(access_scope="unknown"), grant(permissions=None),
                                grant(permissions={"view_lcr": True}), grant(permissions=[None])])
def test_invalid_membership_or_grant_fails_closed(g):
    assert not evaluate_caregiver_grant(g, "view_lcr").allowed

def test_documents_only_is_hard_scope_ceiling():
    g = grant(access_scope="documents_only", permissions=["view_documents", "view_lcr"])
    assert evaluate_caregiver_grant(g, "view_documents").allowed
    assert not evaluate_caregiver_grant(g, "view_lcr").allowed
    assert not evaluate_caregiver_grant(g, "manage_handoffs").allowed

def test_relationship_and_member_flag_do_not_grant_family_permissions():
    g = grant(role="family", can_manage_members=True, permissions=["view_documents"])
    assert caregiver_has_permission(g, "view_documents")
    assert not caregiver_has_permission(g, "view_lcr")

def test_primary_authority_requires_both_persisted_attributes():
    assert evaluate_caregiver_grant(grant(role="primary", can_manage_members=True, permissions=[]), "view_lcr").allowed
    assert not evaluate_caregiver_grant(grant(role="primary", can_manage_members=False, permissions=[]), "view_lcr").allowed

def test_denial_is_generic_and_policy_reason_is_recorded(monkeypatch):
    import app.services.caregiver_permissions as mod
    captured = {}
    monkeypatch.setattr(mod, "persist_denied_decision", lambda db, **kw: captured.update(kw))
    class Query:
        def filter(self, *a): return self
        def populate_existing(self): return self
        def with_for_update(self, **kw): return self
        def first(self): return grant(permissions=["view_documents"])
    class DB:
        def query(self, model): return Query()
    with pytest.raises(HTTPException) as e:
        require_caregiver_permission(DB(), "p", "c", "view_lcr")
    assert e.value.status_code == 403
    assert e.value.detail == "This caregiver is not authorized to perform this operation."
    assert captured["reason_code"] == "permission_not_granted"
