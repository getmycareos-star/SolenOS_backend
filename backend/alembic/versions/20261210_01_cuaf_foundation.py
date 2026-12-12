"""Create the Caregiver Understanding & Authorization Framework ledger."""
from alembic import op
import sqlalchemy as sa

revision = "20261210_01_cuaf_foundation"
down_revision = "20261209_12_claim_dependency_snapshot"
branch_labels = None
depends_on = None


def upgrade():
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        raise RuntimeError("CUAF persistence requires PostgreSQL.")
    inspector = sa.inspect(bind)
    required = {"persons", "caregivers"}
    missing = required - set(inspector.get_table_names())
    if missing:
        raise RuntimeError("CUAF requires existing identity tables: " + ", ".join(sorted(missing)))

    if not inspector.has_table("cuaf_interactions"):
        op.create_table(
            "cuaf_interactions",
            sa.Column("id", sa.String(36), primary_key=True),
            sa.Column("person_id", sa.String(), sa.ForeignKey("persons.id", ondelete="CASCADE"), nullable=False),
            sa.Column("caregiver_id", sa.String(), sa.ForeignKey("caregivers.id", ondelete="CASCADE"), nullable=False),
            sa.Column("channel", sa.String(40), nullable=False),
            sa.Column("source_text", sa.Text(), nullable=False),
            sa.Column("intent", sa.String(80), nullable=False),
            sa.Column("subject_id", sa.String(), nullable=True),
            sa.Column("understanding_status", sa.String(40), nullable=False),
            sa.Column("context_status", sa.String(32), nullable=False, server_default="not_checked"),
            sa.Column("state", sa.String(48), nullable=False),
            sa.Column("current_interpretation_id", sa.String(36), nullable=True),
            sa.Column("version", sa.Integer(), nullable=False, server_default="1"),
            sa.Column("confirmed_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("rejected_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.CheckConstraint("version >= 1", name="ck_cuaf_interactions_version"),
        )
    if not inspector.has_table("cuaf_interpretations"):
        op.create_table(
            "cuaf_interpretations",
            sa.Column("id", sa.String(36), primary_key=True),
            sa.Column("interaction_id", sa.String(36), sa.ForeignKey("cuaf_interactions.id", ondelete="CASCADE"), nullable=False),
            sa.Column("person_id", sa.String(), sa.ForeignKey("persons.id", ondelete="CASCADE"), nullable=False),
            sa.Column("caregiver_id", sa.String(), sa.ForeignKey("caregivers.id", ondelete="CASCADE"), nullable=False),
            sa.Column("revision", sa.Integer(), nullable=False),
            sa.Column("interpretation", sa.JSON(), nullable=False),
            sa.Column("understanding_status", sa.String(40), nullable=False),
            sa.Column("ambiguity_items", sa.JSON(), nullable=False, server_default=sa.text("'[]'::json")),
            sa.Column("missing_context", sa.JSON(), nullable=False, server_default=sa.text("'[]'::json")),
            sa.Column("conflicts", sa.JSON(), nullable=False, server_default=sa.text("'[]'::json")),
            sa.Column("context_verification", sa.JSON(), nullable=False, server_default=sa.text("'{}'::json")),
            sa.Column("origin", sa.String(32), nullable=False, server_default="system_proposed"),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.UniqueConstraint("interaction_id", "revision", name="uq_cuaf_interpretation_revision"),
        )
    if not inspector.has_table("cuaf_clarifications"):
        op.create_table(
            "cuaf_clarifications",
            sa.Column("id", sa.String(36), primary_key=True),
            sa.Column("interaction_id", sa.String(36), sa.ForeignKey("cuaf_interactions.id", ondelete="CASCADE"), nullable=False),
            sa.Column("person_id", sa.String(), sa.ForeignKey("persons.id", ondelete="CASCADE"), nullable=False),
            sa.Column("caregiver_id", sa.String(), sa.ForeignKey("caregivers.id", ondelete="CASCADE"), nullable=False),
            sa.Column("question", sa.Text(), nullable=False),
            sa.Column("response", sa.Text(), nullable=True),
            sa.Column("response_kind", sa.String(32), nullable=False, server_default="awaiting_response"),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.Column("responded_at", sa.DateTime(timezone=True), nullable=True),
        )
    if not inspector.has_table("cuaf_action_proposals"):
        op.create_table(
            "cuaf_action_proposals",
            sa.Column("id", sa.String(36), primary_key=True),
            sa.Column("interaction_id", sa.String(36), sa.ForeignKey("cuaf_interactions.id", ondelete="RESTRICT"), nullable=False),
            sa.Column("person_id", sa.String(), sa.ForeignKey("persons.id", ondelete="CASCADE"), nullable=False),
            sa.Column("caregiver_id", sa.String(), sa.ForeignKey("caregivers.id", ondelete="CASCADE"), nullable=False),
            sa.Column("operation", sa.String(120), nullable=False),
            sa.Column("risk_level", sa.String(24), nullable=False),
            sa.Column("payload", sa.JSON(), nullable=False),
            sa.Column("payload_sha256", sa.String(64), nullable=False),
            sa.Column("policy_version", sa.String(80), nullable=False),
            sa.Column("status", sa.String(40), nullable=False, server_default="awaiting_approval"),
            sa.Column("idempotency_key", sa.String(128), nullable=False),
            sa.Column("expires_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.UniqueConstraint("person_id", "idempotency_key", name="uq_cuaf_action_proposal_idempotency"),
        )
    if not inspector.has_table("cuaf_authorizations"):
        op.create_table(
            "cuaf_authorizations",
            sa.Column("id", sa.String(36), primary_key=True),
            sa.Column("proposal_id", sa.String(36), sa.ForeignKey("cuaf_action_proposals.id", ondelete="RESTRICT"), nullable=False),
            sa.Column("person_id", sa.String(), sa.ForeignKey("persons.id", ondelete="CASCADE"), nullable=False),
            sa.Column("caregiver_id", sa.String(), sa.ForeignKey("caregivers.id", ondelete="CASCADE"), nullable=False),
            sa.Column("decision", sa.String(16), nullable=False),
            sa.Column("approved_payload_sha256", sa.String(64), nullable=False),
            sa.Column("decision_version", sa.Integer(), nullable=False),
            sa.Column("authorization_source", sa.String(32), nullable=False, server_default="explicit"),
            sa.Column("reason", sa.Text(), nullable=True),
            sa.Column("decided_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.Column("expires_at", sa.DateTime(timezone=True), nullable=True),
            sa.UniqueConstraint("proposal_id", "decision_version", name="uq_cuaf_authorization_proposal_version"),
        )
    if not inspector.has_table("cuaf_permission_grants"):
        op.create_table(
            "cuaf_permission_grants",
            sa.Column("id", sa.String(36), primary_key=True),
            sa.Column("person_id", sa.String(), sa.ForeignKey("persons.id", ondelete="CASCADE"), nullable=False),
            sa.Column("caregiver_id", sa.String(), sa.ForeignKey("caregivers.id", ondelete="CASCADE"), nullable=False),
            sa.Column("integration", sa.String(100), nullable=False),
            sa.Column("capability", sa.String(120), nullable=False),
            sa.Column("resource_scope", sa.JSON(), nullable=False, server_default=sa.text("'{}'::json")),
            sa.Column("granted_by_caregiver_id", sa.String(), sa.ForeignKey("caregivers.id", ondelete="SET NULL"), nullable=True),
            sa.Column("granted_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.Column("expires_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("revoked_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("revocation_reason", sa.Text(), nullable=True),
        )
    if not inspector.has_table("cuaf_execution_records"):
        op.create_table(
            "cuaf_execution_records",
            sa.Column("id", sa.String(36), primary_key=True),
            sa.Column("proposal_id", sa.String(36), sa.ForeignKey("cuaf_action_proposals.id", ondelete="RESTRICT"), nullable=False),
            sa.Column("authorization_id", sa.String(36), sa.ForeignKey("cuaf_authorizations.id", ondelete="RESTRICT"), nullable=False),
            sa.Column("person_id", sa.String(), sa.ForeignKey("persons.id", ondelete="CASCADE"), nullable=False),
            sa.Column("caregiver_id", sa.String(), sa.ForeignKey("caregivers.id", ondelete="CASCADE"), nullable=False),
            sa.Column("idempotency_key", sa.String(128), nullable=False),
            sa.Column("payload_sha256", sa.String(64), nullable=False),
            sa.Column("status", sa.String(32), nullable=False),
            sa.Column("result", sa.JSON(), nullable=False, server_default=sa.text("'{}'::json")),
            sa.Column("failure_code", sa.String(100), nullable=True),
            sa.Column("executed_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("verified_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.UniqueConstraint("person_id", "idempotency_key", name="uq_cuaf_execution_idempotency"),
        )
    if not inspector.has_table("cuaf_audit_events"):
        op.create_table(
            "cuaf_audit_events",
            sa.Column("id", sa.String(36), primary_key=True),
            sa.Column("person_id", sa.String(), sa.ForeignKey("persons.id", ondelete="CASCADE"), nullable=False),
            sa.Column("caregiver_id", sa.String(), sa.ForeignKey("caregivers.id", ondelete="SET NULL"), nullable=True),
            sa.Column("interaction_id", sa.String(36), sa.ForeignKey("cuaf_interactions.id", ondelete="SET NULL"), nullable=True),
            sa.Column("proposal_id", sa.String(36), sa.ForeignKey("cuaf_action_proposals.id", ondelete="SET NULL"), nullable=True),
            sa.Column("event_type", sa.String(80), nullable=False),
            sa.Column("outcome", sa.String(32), nullable=False),
            sa.Column("policy_version", sa.String(80), nullable=False),
            sa.Column("details", sa.JSON(), nullable=False, server_default=sa.text("'{}'::json")),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        )

    indexes = [
        ("ix_cuaf_interactions_person_created", "cuaf_interactions", ["person_id", "created_at"]),
        ("ix_cuaf_interactions_caregiver_state", "cuaf_interactions", ["caregiver_id", "state"]),
        ("ix_cuaf_interpretations_interaction", "cuaf_interpretations", ["interaction_id", "created_at"]),
        ("ix_cuaf_clarifications_interaction", "cuaf_clarifications", ["interaction_id", "created_at"]),
        ("ix_cuaf_action_proposals_person_status", "cuaf_action_proposals", ["person_id", "status", "created_at"]),
        ("ix_cuaf_authorizations_person_decided", "cuaf_authorizations", ["person_id", "decided_at"]),
        ("ix_cuaf_permission_grants_scope", "cuaf_permission_grants", ["person_id", "caregiver_id", "integration", "capability"]),
        ("ix_cuaf_execution_proposal_created", "cuaf_execution_records", ["proposal_id", "created_at"]),
        ("ix_cuaf_audit_person_created", "cuaf_audit_events", ["person_id", "created_at"]),
        ("ix_cuaf_audit_interaction_created", "cuaf_audit_events", ["interaction_id", "created_at"]),
    ]
    inspector = sa.inspect(bind)
    for name, table, columns in indexes:
        existing = {item["name"] for item in inspector.get_indexes(table)}
        if name not in existing:
            op.create_index(name, table, columns)

    # Defense in depth: every CUAF row is scoped to the verified transaction
    # identity. API filters and SCAL checks remain mandatory as well.
    scoped_tables = (
        "cuaf_interactions", "cuaf_interpretations", "cuaf_clarifications",
        "cuaf_action_proposals", "cuaf_authorizations", "cuaf_permission_grants",
        "cuaf_execution_records",
    )
    for table in scoped_tables:
        bind.execute(sa.text(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY"))
        bind.execute(sa.text(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY"))
        policy = table + "_scope_policy"
        bind.execute(sa.text(f"DROP POLICY IF EXISTS {policy} ON {table}"))
        bind.execute(sa.text(f"""
            CREATE POLICY {policy} ON {table}
            USING (
                person_id = NULLIF(current_setting('app.current_person_id', true), '')
                AND caregiver_id = NULLIF(current_setting('app.current_caregiver_id', true), '')
            )
            WITH CHECK (
                person_id = NULLIF(current_setting('app.current_person_id', true), '')
                AND caregiver_id = NULLIF(current_setting('app.current_caregiver_id', true), '')
            )
        """))

    # Audit events may be attributed to a caregiver or to a system actor.
    # Caregiver-attributed events remain private to that caregiver session.
    bind.execute(sa.text("ALTER TABLE cuaf_audit_events ENABLE ROW LEVEL SECURITY"))
    bind.execute(sa.text("ALTER TABLE cuaf_audit_events FORCE ROW LEVEL SECURITY"))
    bind.execute(sa.text("DROP POLICY IF EXISTS cuaf_audit_events_scope_policy ON cuaf_audit_events"))
    bind.execute(sa.text("""
        CREATE POLICY cuaf_audit_events_scope_policy ON cuaf_audit_events
        USING (
            person_id = NULLIF(current_setting('app.current_person_id', true), '')
            AND (
                caregiver_id IS NULL
                OR caregiver_id = NULLIF(current_setting('app.current_caregiver_id', true), '')
            )
        )
        WITH CHECK (
            person_id = NULLIF(current_setting('app.current_person_id', true), '')
            AND (
                caregiver_id IS NULL
                OR caregiver_id = NULLIF(current_setting('app.current_caregiver_id', true), '')
            )
        )
    """))

    # Protect immutable source, interpretation, authorization and execution
    # evidence even if a future route bypasses the ORM's append-only listener.
    bind.execute(sa.text("""
        CREATE OR REPLACE FUNCTION reject_cuaf_immutable_update()
        RETURNS trigger AS $cuaf$
        BEGIN
            RAISE EXCEPTION 'CUAF table % is append-only', TG_TABLE_NAME;
        END;
        $cuaf$ LANGUAGE plpgsql
    """))
    for table in (
        "cuaf_interpretations", "cuaf_authorizations",
        "cuaf_execution_records", "cuaf_audit_events",
    ):
        trigger = "trg_" + table + "_no_update"
        bind.execute(sa.text(f"DROP TRIGGER IF EXISTS {trigger} ON {table}"))
        bind.execute(sa.text(f"""
            CREATE TRIGGER {trigger}
            BEFORE UPDATE ON {table}
            FOR EACH ROW EXECUTE FUNCTION reject_cuaf_immutable_update()
        """))

    # TRUNCATE does not fire row-level immutability triggers and bypasses RLS.
    # Protect every governance ledger table at the statement boundary as well.
    bind.execute(sa.text("""
        CREATE OR REPLACE FUNCTION reject_cuaf_ledger_truncate()
        RETURNS trigger AS $cuaf$
        BEGIN
            RAISE EXCEPTION 'CUAF governance tables cannot be truncated';
        END;
        $cuaf$ LANGUAGE plpgsql
    """))
    for table in (
        "cuaf_interactions", "cuaf_interpretations", "cuaf_clarifications",
        "cuaf_action_proposals", "cuaf_authorizations", "cuaf_permission_grants",
        "cuaf_execution_records", "cuaf_audit_events",
    ):
        trigger = "trg_" + table + "_no_truncate"
        bind.execute(sa.text(f"DROP TRIGGER IF EXISTS {trigger} ON {table}"))
        bind.execute(sa.text(f"""
            CREATE TRIGGER {trigger}
            BEFORE TRUNCATE ON {table}
            FOR EACH STATEMENT EXECUTE FUNCTION reject_cuaf_ledger_truncate()
        """))

    bind.execute(sa.text("""
        CREATE OR REPLACE FUNCTION protect_cuaf_ledger_delete()
        RETURNS trigger AS $cuaf$
        BEGIN
            -- Privacy erasure cascades from the care-recipient/caregiver owner.
            -- Direct module deletion is never a substitute for a governed state transition.
            IF pg_trigger_depth() > 1 THEN
                RETURN OLD;
            END IF;
            RAISE EXCEPTION 'CUAF governance history cannot be directly deleted; use the approved privacy-erasure workflow';
        END;
        $cuaf$ LANGUAGE plpgsql
    """))
    for table in (
        "cuaf_interactions", "cuaf_interpretations", "cuaf_clarifications",
        "cuaf_action_proposals", "cuaf_authorizations", "cuaf_permission_grants",
        "cuaf_execution_records", "cuaf_audit_events",
    ):
        trigger = "trg_" + table + "_no_direct_delete"
        bind.execute(sa.text(f"DROP TRIGGER IF EXISTS {trigger} ON {table}"))
        bind.execute(sa.text(f"""
            CREATE TRIGGER {trigger}
            BEFORE DELETE ON {table}
            FOR EACH ROW EXECUTE FUNCTION protect_cuaf_ledger_delete()
        """))

    bind.execute(sa.text("""
        CREATE OR REPLACE FUNCTION protect_cuaf_interaction_source()
        RETURNS trigger AS $cuaf$
        BEGIN
            IF NEW.person_id IS DISTINCT FROM OLD.person_id
               OR NEW.caregiver_id IS DISTINCT FROM OLD.caregiver_id
               OR NEW.channel IS DISTINCT FROM OLD.channel
               OR NEW.source_text IS DISTINCT FROM OLD.source_text
               OR NEW.intent IS DISTINCT FROM OLD.intent
               OR NEW.subject_id IS DISTINCT FROM OLD.subject_id THEN
                RAISE EXCEPTION 'CUAF original interaction source is immutable';
            END IF;
            RETURN NEW;
        END;
        $cuaf$ LANGUAGE plpgsql
    """))
    bind.execute(sa.text("DROP TRIGGER IF EXISTS trg_cuaf_interactions_source_immutable ON cuaf_interactions"))
    bind.execute(sa.text("""
        CREATE TRIGGER trg_cuaf_interactions_source_immutable
        BEFORE UPDATE ON cuaf_interactions
        FOR EACH ROW EXECUTE FUNCTION protect_cuaf_interaction_source()
    """))

    bind.execute(sa.text("""
        CREATE OR REPLACE FUNCTION protect_cuaf_action_payload()
        RETURNS trigger AS $cuaf$
        BEGIN
            IF NEW.person_id IS DISTINCT FROM OLD.person_id
               OR NEW.caregiver_id IS DISTINCT FROM OLD.caregiver_id
               OR NEW.interaction_id IS DISTINCT FROM OLD.interaction_id
               OR NEW.operation IS DISTINCT FROM OLD.operation
               OR NEW.payload::jsonb IS DISTINCT FROM OLD.payload::jsonb
               OR NEW.payload_sha256 IS DISTINCT FROM OLD.payload_sha256
               OR NEW.idempotency_key IS DISTINCT FROM OLD.idempotency_key
               OR NEW.policy_version IS DISTINCT FROM OLD.policy_version THEN
                RAISE EXCEPTION 'CUAF approved action payload is immutable';
            END IF;
            RETURN NEW;
        END;
        $cuaf$ LANGUAGE plpgsql
    """))
    bind.execute(sa.text("DROP TRIGGER IF EXISTS trg_cuaf_action_payload_immutable ON cuaf_action_proposals"))
    bind.execute(sa.text("""
        CREATE TRIGGER trg_cuaf_action_payload_immutable
        BEFORE UPDATE ON cuaf_action_proposals
        FOR EACH ROW EXECUTE FUNCTION protect_cuaf_action_payload()
    """))

    bind.execute(sa.text("""
        CREATE OR REPLACE FUNCTION protect_cuaf_permission_scope()
        RETURNS trigger AS $cuaf$
        BEGIN
            IF NEW.person_id IS DISTINCT FROM OLD.person_id
               OR NEW.caregiver_id IS DISTINCT FROM OLD.caregiver_id
               OR NEW.integration IS DISTINCT FROM OLD.integration
               OR NEW.capability IS DISTINCT FROM OLD.capability
               OR NEW.resource_scope IS DISTINCT FROM OLD.resource_scope
               OR NEW.granted_by_caregiver_id IS DISTINCT FROM OLD.granted_by_caregiver_id
               OR NEW.granted_at IS DISTINCT FROM OLD.granted_at
               OR NEW.expires_at IS DISTINCT FROM OLD.expires_at
               OR (OLD.revoked_at IS NOT NULL AND NEW.revoked_at IS NULL) THEN
                RAISE EXCEPTION 'CUAF permission scope cannot be changed or reactivated';
            END IF;
            RETURN NEW;
        END;
        $cuaf$ LANGUAGE plpgsql
    """))
    bind.execute(sa.text("DROP TRIGGER IF EXISTS trg_cuaf_permission_scope_immutable ON cuaf_permission_grants"))
    bind.execute(sa.text("""
        CREATE TRIGGER trg_cuaf_permission_scope_immutable
        BEFORE UPDATE ON cuaf_permission_grants
        FOR EACH ROW EXECUTE FUNCTION protect_cuaf_permission_scope()
    """))


def downgrade():
    raise RuntimeError("CUAF authorization and audit history is retained; destructive downgrade is prohibited.")
