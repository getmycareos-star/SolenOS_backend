from app.services.cuaf import (
    CUAF_POLICY_VERSION,
    OPERATION_POLICIES,
    payload_fingerprint,
)


def test_cuaf_policy_has_non_downgradable_high_risk_operations():
    assert CUAF_POLICY_VERSION == "cuaf.v1"
    for operation in (
        "lcr.assertion.create",
        "lcr.assertion.correct",
        "lcr.record.delete",
        "handoff.send",
        "provider.message.send",
        "medication.change",
    ):
        policy = OPERATION_POLICIES[operation]
        assert policy["approval"] == "explicit"
        assert policy["standing"] is False
        assert policy["risk"] in {"high", "critical"}


def test_module_operations_keep_user_intent_and_high_risk_approval_distinct():
    assert OPERATION_POLICIES["daily.capture"]["approval"] == "user_initiated"
    assert OPERATION_POLICIES["appointment.workspace.save"]["approval"] == "user_initiated"
    assert OPERATION_POLICIES["document.candidate.accept"]["approval"] == "explicit"
    assert OPERATION_POLICIES["handoff.send"]["approval"] == "explicit"
    assert OPERATION_POLICIES["plugin.execute"]["approval"] == "explicit"


def test_standing_permissions_are_limited_to_read_and_import_capabilities():
    standing = {
        operation for operation, policy in OPERATION_POLICIES.items()
        if policy["standing"]
    }
    assert standing == {"calendar.read", "calendar.import"}
    assert all(OPERATION_POLICIES[item]["risk"] in {"low", "medium"} for item in standing)


def test_payload_fingerprint_is_order_independent_and_content_sensitive():
    first = {"recipient": "provider-1", "message": "Please call me"}
    reordered = {"message": "Please call me", "recipient": "provider-1"}
    changed = {"recipient": "provider-2", "message": "Please call me"}
    assert payload_fingerprint(first) == payload_fingerprint(reordered)
    assert payload_fingerprint(first) != payload_fingerprint(changed)
    assert len(payload_fingerprint(first)) == 64
