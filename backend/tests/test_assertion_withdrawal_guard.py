from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from app.api.care_continuity import _require_assertion_transition_applied


def test_assertion_withdrawal_guard_accepts_exactly_one_conditional_update():
    _require_assertion_transition_applied(
        SimpleNamespace(rowcount=1), transition="withdrawing it",
    )


@pytest.mark.parametrize("rowcount", [0, 2, -1, None])
def test_assertion_withdrawal_guard_rejects_stale_or_ambiguous_updates(rowcount):
    with pytest.raises(HTTPException) as exc:
        _require_assertion_transition_applied(
            SimpleNamespace(rowcount=rowcount), transition="withdrawing it",
        )
    assert exc.value.status_code == 409
    assert "changed while it was being reviewed" in exc.value.detail
