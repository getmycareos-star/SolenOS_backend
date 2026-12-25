"""Enforce database-level immutability for care dependency reassessment history."""

from alembic import op

revision = "20261225_01_care_dependency_reassessment_immutable"
down_revision = "20261224_02_merge_upload_workspace_heads"
branch_labels = None
depends_on = None

TABLE = "care_dependency_reassessments"
FUNCTION = "reject_care_dependency_reassessment_mutation"
TRIGGER = "trg_care_dependency_reassessments_append_only"


def upgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        raise RuntimeError("Care dependency reassessment history requires PostgreSQL.")

    op.execute(f"""
        CREATE OR REPLACE FUNCTION {FUNCTION}()
        RETURNS trigger AS $$
        BEGIN
            RAISE EXCEPTION
                'care dependency reassessment history is append-only; append a superseding outcome instead';
        END;
        $$ LANGUAGE plpgsql
    """)
    op.execute(f"DROP TRIGGER IF EXISTS {TRIGGER} ON {TABLE}")
    op.execute(f"""
        CREATE TRIGGER {TRIGGER}
        BEFORE UPDATE OR DELETE ON {TABLE}
        FOR EACH ROW EXECUTE FUNCTION {FUNCTION}()
    """)


def downgrade() -> None:
    # Preserve the safety boundary on downgrade. Removing an immutable-history
    # guard would make previously committed correction outcomes mutable.
    return
