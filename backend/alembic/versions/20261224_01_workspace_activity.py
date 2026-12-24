"""Persist acknowledged caregiver-specific Today visit boundaries."""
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

    inspector = sa.inspect(bind)
    if not inspector.has_table("caregiver_workspace_visits"):
        op.create_table(
            "caregiver_workspace_visits",
            sa.Column("id", sa.String(length=36), primary_key=True, nullable=False),
            sa.Column("person_id", sa.String(), sa.ForeignKey("persons.id", ondelete="CASCADE"), nullable=False),
            sa.Column("caregiver_id", sa.String(), sa.ForeignKey("caregivers.id", ondelete="CASCADE"), nullable=False),
            sa.Column("first_visit_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("last_confirmed_visit_id", sa.String(length=36), nullable=True),
            sa.Column("last_confirmed_visit_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("pending_visit_id", sa.String(length=36), nullable=True),
            sa.Column("pending_visit_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
            sa.UniqueConstraint("person_id", "caregiver_id", name="uq_workspace_visit_person_caregiver"),
        )
        op.create_index("ix_caregiver_workspace_visits_person_id", "caregiver_workspace_visits", ["person_id"])
        op.create_index("ix_caregiver_workspace_visits_caregiver_id", "caregiver_workspace_visits", ["caregiver_id"])
        op.create_index(
            "ix_workspace_visit_actor_confirmed",
            "caregiver_workspace_visits",
            ["person_id", "caregiver_id", "last_confirmed_visit_at"],
        )
    else:
        # The baseline migration creates every currently registered ORM table.
        # A fresh database may therefore already contain this table before this
        # feature migration runs. Validate rather than recreate or silently
        # accept a partial/incompatible table.
        expected = {
            "id", "person_id", "caregiver_id", "first_visit_at",
            "last_confirmed_visit_id", "last_confirmed_visit_at",
            "pending_visit_id", "pending_visit_at", "updated_at",
        }
        actual = {column["name"] for column in inspector.get_columns("caregiver_workspace_visits")}
        if not expected.issubset(actual):
            missing = sorted(expected - actual)
            raise RuntimeError(
                "caregiver_workspace_visits exists with an incomplete schema; "
                f"missing columns: {', '.join(missing)}"
            )
        unique_constraints = {
            item.get("name") for item in inspector.get_unique_constraints("caregiver_workspace_visits")
        }
        if "uq_workspace_visit_person_caregiver" not in unique_constraints:
            raise RuntimeError(
                "caregiver_workspace_visits exists without its person/caregiver uniqueness constraint; "
                "refusing to infer or rewrite existing visit ownership."
            )
        indexes = {item.get("name") for item in inspector.get_indexes("caregiver_workspace_visits")}
        required_indexes = {
            "ix_caregiver_workspace_visits_person_id": ["person_id"],
            "ix_caregiver_workspace_visits_caregiver_id": ["caregiver_id"],
            "ix_workspace_visit_actor_confirmed": ["person_id", "caregiver_id", "last_confirmed_visit_at"],
        }
        for index_name, columns in required_indexes.items():
            if index_name not in indexes:
                op.create_index(index_name, "caregiver_workspace_visits", columns)

    bind.execute(sa.text("ALTER TABLE caregiver_workspace_visits ENABLE ROW LEVEL SECURITY"))
    bind.execute(sa.text("ALTER TABLE caregiver_workspace_visits FORCE ROW LEVEL SECURITY"))
    bind.execute(sa.text("""
        DO $
        BEGIN
            IF NOT EXISTS (
                SELECT 1 FROM pg_policies
                WHERE schemaname = current_schema()
                  AND tablename = 'caregiver_workspace_visits'
                  AND policyname = 'caregiver_workspace_visits_scope_policy'
            ) THEN
                CREATE POLICY caregiver_workspace_visits_scope_policy
                ON caregiver_workspace_visits
                USING (
                    person_id = NULLIF(current_setting('app.current_person_id', true), '')
                    AND caregiver_id = NULLIF(current_setting('app.current_caregiver_id', true), '')
                )
                WITH CHECK (
                    person_id = NULLIF(current_setting('app.current_person_id', true), '')
                    AND caregiver_id = NULLIF(current_setting('app.current_caregiver_id', true), '')
                );
            END IF;
        END
        $;
    """))


def downgrade():
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        raise RuntimeError("Workspace activity persistence requires PostgreSQL.")
    op.drop_table("caregiver_workspace_visits")
