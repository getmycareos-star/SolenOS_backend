"""Create the Caregiver Understanding & Authorization Framework ledger."""
from alembic import op
import sqlalchemy as sa

revision = "20261210_01_cuaf_foundation"
down_revision = "20261209_11_adaptation_revision_dimensions"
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
        ("ix_cuaf_authorizations_person_created", "cuaf_authorizations", ["person_id", "created_at"]),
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


def downgrade():
    raise RuntimeError("CUAF authorization and audit history is retained; destructive downgrade is prohibited.")
