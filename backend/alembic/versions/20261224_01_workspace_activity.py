"""Persist caregiver-specific Today workspace visit boundaries."""
from alembic import op
import sqlalchemy as sa

revision = "20261224_01_workspace_activity"
down_revision = "20261220_01_cuaf_trigger_search_path"
branch_labels = None
depends_on = None


def upgrade():
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        raise RuntimeError("Workspace activity persistence requires PostgreSQL.")

    op.create_table(
        "caregiver_workspace_visits",
        sa.Column("id", sa.String(length=36), primary_key=True, nullable=False),
        sa.Column("person_id", sa.String(), sa.ForeignKey("persons.id", ondelete="CASCADE"), nullable=False),
        sa.Column("caregiver_id", sa.String(), sa.ForeignKey("caregivers.id", ondelete="CASCADE"), nullable=False),
        sa.Column("visit_id", sa.String(length=36), nullable=False),
        sa.Column("previous_visit_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("opened_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.UniqueConstraint("person_id", "caregiver_id", "visit_id", name="uq_workspace_visit_actor_request"),
    )
    op.create_index("ix_caregiver_workspace_visits_person_id", "caregiver_workspace_visits", ["person_id"])
    op.create_index("ix_caregiver_workspace_visits_caregiver_id", "caregiver_workspace_visits", ["caregiver_id"])
    op.create_index(
        "ix_workspace_visit_actor_opened",
        "caregiver_workspace_visits",
        ["person_id", "caregiver_id", "opened_at"],
    )

    bind.execute(sa.text("ALTER TABLE caregiver_workspace_visits ENABLE ROW LEVEL SECURITY"))
    bind.execute(sa.text("ALTER TABLE caregiver_workspace_visits FORCE ROW LEVEL SECURITY"))
    bind.execute(sa.text("""
        CREATE POLICY caregiver_workspace_visits_scope_policy
        ON caregiver_workspace_visits
        USING (
            person_id = NULLIF(current_setting('app.current_person_id', true), '')
            AND caregiver_id = NULLIF(current_setting('app.current_caregiver_id', true), '')
        )
        WITH CHECK (
            person_id = NULLIF(current_setting('app.current_person_id', true), '')
            AND caregiver_id = NULLIF(current_setting('app.current_caregiver_id', true), '')
        )
    """))


def downgrade():
    raise RuntimeError(
        "Workspace visit history is retained for auditability; use a reviewed data-retention migration."
    )
