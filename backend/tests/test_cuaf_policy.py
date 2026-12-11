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


def test_understanding_confirmation_accepts_explicit_subject_confirmation():
    import inspect
    from app.services.cuaf import confirm_understanding

    parameters = inspect.signature(confirm_understanding).parameters
    assert "subject_confirmed" in parameters
    assert parameters["subject_confirmed"].default is False


def test_assertion_mutation_guard_covers_new_dirty_and_deleted_rows():
    from pathlib import Path

    source = Path(__file__).parents[1] / "app" / "services" / "care_continuity.py"
    code = source.read_text(encoding="utf-8")
    guard_start = code.index("def _enforce_cuaf_care_assertion_mutations")
    guard_end = code.index("\ndef create_assertion(", guard_start)
    guard = code[guard_start:guard_end]
    assert "session.new" in guard
    assert "session.dirty" in guard
    assert "session.deleted" in guard
    assert "lcr.assertion.create" in guard
    assert "lcr.assertion.correct" in guard
