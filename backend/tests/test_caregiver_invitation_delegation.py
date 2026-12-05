from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from app.api.caregiver_access import (
    _delegable_invitation_permissions,
    _invitation_permissions_remain_authorized,
)


def grant(**overrides):
    values = {
        "role": "primary",
        "status": "active",
        "revoked_at": None,
        "access_scope": "full_record",
        "can_manage_members": True,
        "permissions": ["view_lcr", "add_evidence", "manage_handoffs"],
    }
    values.update(overrides)
    return SimpleNamespace(**values)


def test_inviter_can_delegate_only_permissions_they_currently_hold():
    inviter = grant()
    delegated = _delegable_invitation_permissions(inviter)
    assert delegated == ["add_evidence", "manage_handoffs", "view_lcr"]
    assert "view_documents" not in delegated
    assert "manage_members" not in delegated
    assert "manage_own_privacy_requests" not in delegated


@pytest.mark.parametrize(
    "permissions",
    [None, "view_lcr", {"view_lcr": True}, ["view_lcr", None]],
)
def test_malformed_inviter_permissions_cannot_be_delegated(permissions):
    with pytest.raises(HTTPException) as exc:
        _delegable_invitation_permissions(grant(permissions=permissions))
    assert exc.value.status_code == 403


def test_pending_invitation_is_invalidated_when_inviter_loses_a_delegated_permission():
    inviter = grant(permissions=["view_lcr", "add_evidence"])
    invitation_permissions = ["view_lcr", "add_evidence"]
    assert _invitation_permissions_remain_authorized(invitation_permissions, inviter)

    inviter.permissions = ["view_lcr"]
    assert not _invitation_permissions_remain_authorized(invitation_permissions, inviter)


def test_pending_invitation_cannot_escalate_even_if_legacy_row_contains_extra_permission():
    inviter = grant(permissions=["view_lcr"])
    assert not _invitation_permissions_remain_authorized(
        ["view_lcr", "view_documents"], inviter
    )


def test_empty_inviter_data_permissions_produce_no_data_access_invitation():
    inviter = grant(permissions=[])
    assert _delegable_invitation_permissions(inviter) == []
    assert _invitation_permissions_remain_authorized([], inviter)
