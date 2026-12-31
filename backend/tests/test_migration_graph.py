from pathlib import Path

from alembic.config import Config
from alembic.script import ScriptDirectory


def test_migration_graph_has_one_canonical_head_and_unique_revision_ids():
    backend_dir = Path(__file__).resolve().parents[1]
    config = Config(str(backend_dir / "alembic.ini"))
    config.set_main_option("script_location", str(backend_dir / "alembic"))
    script = ScriptDirectory.from_config(config)
    revisions = list(script.walk_revisions())
    revision_ids = [revision.revision for revision in revisions]

    assert len(revision_ids) == len(set(revision_ids)), "duplicate Alembic revision IDs found"
    assert len(script.get_heads()) == 1, f"expected one canonical Alembic head, got {script.get_heads()}"

    # These migrations must remain reachable from the canonical head: they add
    # append-only coverage and record baseline/current coverage provenance.
    assert "20261029_10_coverage_immutable" in revision_ids
    assert "20261029_11_cov_prov" in revision_ids
    assert "20261029_12_claim_deps" in revision_ids
    assert "20261029_13_conflict_scope" in revision_ids
    assert "20261029_14_q_answer_hist" in revision_ids
    assert "20261029_16_q_intent" in revision_ids
    assert "20261029_17_pattern_metrics" in revision_ids
    assert "20261029_18_acq_provenance" in revision_ids
    assert "20261029_19_evidence_idem" in revision_ids
    assert "20261029_20_open_loops" in revision_ids
    assert "20261029_21_loop_occ" in revision_ids
    assert "20261029_22_conflict_hist" in revision_ids
    assert "20261029_23_baseline_provenance" in revision_ids
    assert "20261029_24_baseline_history" in revision_ids
    assert "20261029_25_freshness" in revision_ids
    assert "20261029_26_companion_refs" in revision_ids
    assert "20261029_27_completeness" in revision_ids
    assert "20261029_28_conflict_remainder" in revision_ids
    assert "20261029_29_ev_rel_scope" in revision_ids
    assert "20261115_03_correction_processing" in revision_ids
    assert "20261225_01_care_dependency_reassessment_immutable" in revision_ids
    assert "20261225_02_correction_source_payload_immutable" in revision_ids
    assert "20261225_03_dependency_supersession_scope" in revision_ids


def test_handoff_draft_persistence_migration_is_reachable_from_canonical_head():
    backend_dir = Path(__file__).resolve().parents[1]
    config = Config(str(backend_dir / "alembic.ini"))
    config.set_main_option("script_location", str(backend_dir / "alembic"))
    script = ScriptDirectory.from_config(config)
    heads = script.get_heads()
    assert len(heads) == 1, f"expected one canonical Alembic head, got {heads}"
    reachable = {revision.revision for revision in script.walk_revisions(head=heads[0])}
    assert "20261107_05_appt_idempotency" in reachable
    assert "20261126_01_companion_turn_leases" in reachable
    assert "20261126_02_companion_conversation_permission" in reachable
    assert "20261126_03_companion_proposal_idempotency" in reachable



def test_shared_care_permissions_migration_is_reachable_from_canonical_head():
    backend_dir = Path(__file__).resolve().parents[1]
    config = Config(str(backend_dir / "alembic.ini"))
    config.set_main_option("script_location", str(backend_dir / "alembic"))
    script = ScriptDirectory.from_config(config)
    heads = script.get_heads()
    assert len(heads) == 1
    reachable = {revision.revision for revision in script.walk_revisions(head=heads[0])}
    assert "20261120_04_caregiver_operation_permissions" in reachable


def test_reminder_assignment_repair_migration_is_reachable_from_canonical_head():
    backend_dir = Path(__file__).resolve().parents[1]
    config = Config(str(backend_dir / "alembic.ini"))
    config.set_main_option("script_location", str(backend_dir / "alembic"))
    script = ScriptDirectory.from_config(config)
    heads = script.get_heads()
    assert len(heads) == 1
    reachable = {revision.revision for revision in script.walk_revisions(head=heads[0])}
    assert "20261120_05_reminder_assignment_repair" in reachable

def test_caregiver_context_orm_alignment_migration_is_reachable_from_canonical_head():
    backend_dir = Path(__file__).resolve().parents[1]
    config = Config(str(backend_dir / "alembic.ini"))
    config.set_main_option("script_location", str(backend_dir / "alembic"))
    script = ScriptDirectory.from_config(config)
    heads = script.get_heads()
    assert len(heads) == 1
    reachable = {revision.revision for revision in script.walk_revisions(head=heads[0])}
    assert "20261120_10_caregiver_context_model_alignment" in reachable



def test_caregiver_timezone_authority_migration_is_reachable_from_canonical_head():
    backend_dir = Path(__file__).resolve().parents[1]
    config = Config(str(backend_dir / "alembic.ini"))
    config.set_main_option("script_location", str(backend_dir / "alembic"))
    script = ScriptDirectory.from_config(config)
    heads = script.get_heads()
    assert len(heads) == 1
    reachable = {revision.revision for revision in script.walk_revisions(head=heads[0])}
    assert "20261124_01_caregiver_preferences" in reachable
    assert "20261124_02_caregiver_timezone_authority" in reachable
    assert "20261124_03_timezone_notification_provenance" in reachable


def test_individual_dementia_baseline_marker_migration_is_reachable_from_canonical_head():
    backend_dir = Path(__file__).resolve().parents[1]
    config = Config(str(backend_dir / "alembic.ini"))
    config.set_main_option("script_location", str(backend_dir / "alembic"))
    script = ScriptDirectory.from_config(config)
    heads = script.get_heads()
    assert len(heads) == 1
    reachable = {revision.revision for revision in script.walk_revisions(head=heads[0])}
    assert "20261128_01_dementia_knowledge_store" in reachable
    assert "20261128_02_individual_dementia_baseline_marker" in reachable
    assert "20261128_03_dementia_knowledge_review_assignments" in reachable


def test_cuaf_context_verification_migration_is_reachable_from_canonical_head():
    backend_dir = Path(__file__).resolve().parents[1]
    config = Config(str(backend_dir / "alembic.ini"))
    config.set_main_option("script_location", str(backend_dir / "alembic"))
    script = ScriptDirectory.from_config(config)
    heads = script.get_heads()
    assert len(heads) == 1, f"expected one canonical Alembic head, got {heads}"
    reachable = {revision.revision for revision in script.walk_revisions(head=heads[0])}
    assert "20261212_01_cuaf_assertion_database_guard" in reachable
    assert "20261212_02_cuaf_context_verification" in reachable
    assert "20261212_03_merge_calendar_cuaf" in reachable


def test_appointment_booking_lifecycle_migration_is_reachable_from_canonical_head():
    backend_dir = Path(__file__).resolve().parents[1]
    config = Config(str(backend_dir / "alembic.ini"))
    config.set_main_option("script_location", str(backend_dir / "alembic"))
    script = ScriptDirectory.from_config(config)
    heads = script.get_heads()
    assert len(heads) == 1, f"expected one canonical Alembic head, got {heads}"
    reachable = {revision.revision for revision in script.walk_revisions(head=heads[0])}
    assert "20261228_02_appointment_revision_ledger" in reachable
    assert "20261231_01_appointment_booking_lifecycle" in reachable
