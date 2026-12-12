"""Persist append-only correction impact outcomes for downstream care consumers."""
from alembic import op
import sqlalchemy as sa

revision = "20261212_09_care_dependency_reassessments"
down_revision = "20261212_08_cuaf_receipt_lookup"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        raise RuntimeError("Care dependency reassessment outcomes require PostgreSQL.")

    inspector = sa.inspect(bind)
    if not inspector.has_table("care_dependency_reassessments"):
        op.create_table(
            "care_dependency_reassessments",
            sa.Column("id", sa.String(36), primary_key=True),
            sa.Column("person_id", sa.String(), sa.ForeignKey("persons.id", ondelete="CASCADE"), nullable=False),
            sa.Column("correction_id", sa.String(), sa.ForeignKey("corrections.id", ondelete="RESTRICT"), nullable=False),
            sa.Column("changed_record_type", sa.String(80), nullable=False),
            sa.Column("changed_record_id", sa.String(160), nullable=False),
            sa.Column("dependent_type", sa.String(80), nullable=False),
            sa.Column("dependent_id", sa.String(160), nullable=False),
            sa.Column("consumer_kind", sa.String(48), nullable=False),
            sa.Column("dependency_path", sa.JSON(), nullable=False, server_default=sa.text("'[]'")),
            sa.Column("prerequisite_revision_vector", sa.JSON(), nullable=False, server_default=sa.text("'[]'")),
            sa.Column("outcome_status", sa.String(32), nullable=False, server_default="review_required"),
            sa.Column("supersedes_id", sa.String(36), sa.ForeignKey("care_dependency_reassessments.id", ondelete="RESTRICT"), nullable=True),
            sa.Column("reason_code", sa.String(80), nullable=False, server_default="prerequisite_corrected"),
            sa.Column("created_by_caregiver_id", sa.String(), sa.ForeignKey("caregivers.id", ondelete="SET NULL"), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.UniqueConstraint(
                "person_id", "correction_id", "dependent_type", "dependent_id", "outcome_status",
                name="uq_care_dependency_reassessment_consumer_status",
            ),
        )

    inspector = sa.inspect(bind)
    columns = {item["name"] for item in inspector.get_columns("care_dependency_reassessments")}
    if "review_rationale" not in columns:
        op.add_column(
            "care_dependency_reassessments",
            sa.Column("review_rationale", sa.Text(), nullable=True),
        )
    inspector = sa.inspect(bind)
    required = {
        "id", "person_id", "correction_id", "changed_record_type", "changed_record_id",
        "dependent_type", "dependent_id", "consumer_kind", "dependency_path",
        "prerequisite_revision_vector", "outcome_status", "supersedes_id", "review_rationale", "reason_code",
        "created_by_caregiver_id", "created_at",
    }
    columns = {item["name"] for item in inspector.get_columns("care_dependency_reassessments")}
    missing = required - columns
    if missing:
        raise RuntimeError(
            "care_dependency_reassessments is missing required columns: "
            + ", ".join(sorted(missing))
        )

    indexes = {item["name"] for item in inspector.get_indexes("care_dependency_reassessments")}
    if "ix_care_dependency_reassessments_person_consumer" not in indexes:
        op.create_index(
            "ix_care_dependency_reassessments_person_consumer",
            "care_dependency_reassessments",
            ["person_id", "dependent_type", "dependent_id", "created_at"],
        )
    if "ix_care_dependency_reassessments_person_correction" not in indexes:
        op.create_index(
            "ix_care_dependency_reassessments_person_correction",
            "care_dependency_reassessments",
            ["person_id", "correction_id", "created_at"],
        )

    unique_constraints = {
        item["name"] for item in inspector.get_unique_constraints("care_dependency_reassessments")
    }
    if "uq_care_dependency_reassessment_consumer_status" not in unique_constraints:
        op.create_unique_constraint(
            "uq_care_dependency_reassessment_consumer_status",
            "care_dependency_reassessments",
            ["person_id", "correction_id", "dependent_type", "dependent_id", "outcome_status"],
        )

    bind.execute(sa.text("ALTER TABLE care_dependency_reassessments ENABLE ROW LEVEL SECURITY"))
    bind.execute(sa.text("ALTER TABLE care_dependency_reassessments FORCE ROW LEVEL SECURITY"))
    bind.execute(sa.text(
        "DROP POLICY IF EXISTS care_dependency_reassessments_scope_policy "
        "ON care_dependency_reassessments"
    ))
    bind.execute(sa.text("""
        CREATE POLICY care_dependency_reassessments_scope_policy
            ON care_dependency_reassessments
            USING (person_id = NULLIF(current_setting('app.current_person_id', true), ''))
            WITH CHECK (person_id = NULLIF(current_setting('app.current_person_id', true), ''))
    """))
    bind.execute(sa.text("""
        DO $grant$
        BEGIN
            IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'solenos_runtime') THEN
                EXECUTE 'REVOKE UPDATE, DELETE, TRUNCATE ON TABLE care_dependency_reassessments FROM solenos_runtime';
                EXECUTE 'GRANT SELECT, INSERT ON TABLE care_dependency_reassessments TO solenos_runtime';
            END IF;
        END
        $grant$;
    """))


def downgrade() -> None:
    # Retain append-only care audit outcomes on downgrade.
    return
