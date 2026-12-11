"""Append-only caregiver-reported responsibility time estimates.

Revision ID: 20261209_01_crte
Revises: 20261208_04_learning_reviewers
"""
from alembic import op
import sqlalchemy as sa

revision = "20261209_01_crte"
down_revision = "20261208_04_learning_reviewers"
branch_labels = None
depends_on = None


def upgrade():
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        raise RuntimeError("Caregiver responsibility time estimates require PostgreSQL.")
    required = {"persons", "caregivers", "caregiver_profiles", "caregiver_responsibilities"}
    missing = required - set(sa.inspect(bind).get_table_names())
    if missing:
        raise RuntimeError(
            "Caregiver responsibility time estimates require identity and responsibility tables: "
            + ", ".join(sorted(missing))
        )
    inspector = sa.inspect(bind)
    if not inspector.has_table("caregiver_responsibility_time_estimates"):
        op.create_table(
            "caregiver_responsibility_time_estimates",
            sa.Column("id", sa.String(), primary_key=True, nullable=False),
            sa.Column("person_id", sa.String(), sa.ForeignKey("persons.id", ondelete="CASCADE"), nullable=False),
            sa.Column("caregiver_id", sa.String(), sa.ForeignKey("caregivers.id", ondelete="CASCADE"), nullable=False),
            sa.Column("responsibility_id", sa.String(), sa.ForeignKey("caregiver_responsibilities.id", ondelete="CASCADE"), nullable=False),
            sa.Column("report_action", sa.String(16), nullable=False),
            sa.Column("estimated_minutes_per_occurrence", sa.Integer(), nullable=True),
            sa.Column("estimated_occurrences_per_week", sa.Numeric(6, 2), nullable=True),
            sa.Column("supervision_hours_per_week", sa.Numeric(6, 2), nullable=True),
            sa.Column("timezone", sa.String(64), nullable=False),
            sa.Column("effective_from", sa.DateTime(timezone=True), nullable=False),
            sa.Column("recorded_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.Column("provenance", sa.Text(), nullable=False),
            sa.CheckConstraint("report_action IN ('report','withdraw')", name="ck_caregiver_resp_time_action"),
            sa.CheckConstraint(
                "(estimated_minutes_per_occurrence IS NULL AND estimated_occurrences_per_week IS NULL) OR "
                "(estimated_minutes_per_occurrence BETWEEN 1 AND 1440 AND estimated_occurrences_per_week BETWEEN 0 AND 168)",
                name="ck_caregiver_resp_time_duration_frequency",
            ),
            sa.CheckConstraint(
                "supervision_hours_per_week IS NULL OR supervision_hours_per_week BETWEEN 0 AND 168",
                name="ck_caregiver_resp_time_supervision_hours",
            ),
            sa.CheckConstraint(
                "(report_action = 'report' AND (estimated_minutes_per_occurrence IS NOT NULL OR supervision_hours_per_week IS NOT NULL)) OR "
                "(report_action = 'withdraw' AND estimated_minutes_per_occurrence IS NULL AND estimated_occurrences_per_week IS NULL AND supervision_hours_per_week IS NULL)",
                name="ck_caregiver_resp_time_action_payload",
            ),
        )
    inspector = sa.inspect(bind)
    existing_indexes = {item["name"] for item in inspector.get_indexes("caregiver_responsibility_time_estimates")}
    if "ix_caregiver_resp_time_current_lookup" not in existing_indexes:
        op.create_index(
            "ix_caregiver_resp_time_current_lookup",
            "caregiver_responsibility_time_estimates",
            ["person_id", "caregiver_id", "responsibility_id", "recorded_at"],
        )
    bind.execute(sa.text("ALTER TABLE caregiver_responsibility_time_estimates ENABLE ROW LEVEL SECURITY"))
    bind.execute(sa.text("ALTER TABLE caregiver_responsibility_time_estimates FORCE ROW LEVEL SECURITY"))
    bind.execute(sa.text("DROP POLICY IF EXISTS caregiver_responsibility_time_estimates_scope ON caregiver_responsibility_time_estimates"))
    bind.execute(sa.text("""
        CREATE POLICY caregiver_responsibility_time_estimates_scope
        ON caregiver_responsibility_time_estimates
        USING (
            person_id = NULLIF(current_setting('app.current_person_id', true), '')
            AND caregiver_id = NULLIF(current_setting('app.current_caregiver_id', true), '')
        )
        WITH CHECK (
            person_id = NULLIF(current_setting('app.current_person_id', true), '')
            AND caregiver_id = NULLIF(current_setting('app.current_caregiver_id', true), '')
        )
    """))
    bind.execute(sa.text("""
        CREATE OR REPLACE FUNCTION reject_caregiver_responsibility_time_estimate_mutation()
        RETURNS trigger AS $$
        BEGIN
            RAISE EXCEPTION 'Caregiver responsibility time estimates are append-only';
        END;
        $$ LANGUAGE plpgsql
    """))
    bind.execute(sa.text("DROP TRIGGER IF EXISTS caregiver_responsibility_time_estimates_immutable ON caregiver_responsibility_time_estimates"))
    bind.execute(sa.text("""
        CREATE TRIGGER caregiver_responsibility_time_estimates_immutable
        BEFORE UPDATE OR DELETE ON caregiver_responsibility_time_estimates
        FOR EACH ROW EXECUTE FUNCTION reject_caregiver_responsibility_time_estimate_mutation()
    """))


def downgrade():
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        raise RuntimeError("Caregiver responsibility time estimates require PostgreSQL.")
    bind.execute(sa.text("DROP TRIGGER IF EXISTS caregiver_responsibility_time_estimates_immutable ON caregiver_responsibility_time_estimates"))
    bind.execute(sa.text("DROP FUNCTION IF EXISTS reject_caregiver_responsibility_time_estimate_mutation()"))
    op.drop_index("ix_caregiver_resp_time_current_lookup", table_name="caregiver_responsibility_time_estimates")
    op.drop_table("caregiver_responsibility_time_estimates")
