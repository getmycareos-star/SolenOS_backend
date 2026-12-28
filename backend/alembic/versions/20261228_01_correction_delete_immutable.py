"""Reject deletion of original correction history in PostgreSQL."""

from alembic import op

revision = "20261228_01_correction_delete_immutable"
down_revision = "20261225_03_dependency_supersession_scope"
branch_labels = None
depends_on = None

FUNCTION = "prevent_correction_history_delete"
TRIGGER = "trg_corrections_delete_immutable"
TRUNCATE_FUNCTION = "prevent_correction_history_truncate"
TRUNCATE_TRIGGER = "trg_corrections_truncate_immutable"


def upgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        raise RuntimeError("Correction history immutability requires PostgreSQL.")

    op.execute(f"""
        CREATE OR REPLACE FUNCTION {FUNCTION}()
        RETURNS trigger AS $$
        BEGIN
            IF current_setting('solenos.privacy_erasure', true) = 'on' THEN
                RETURN OLD;
            END IF;
            RAISE EXCEPTION
                'correction history is immutable; append a new correction instead of deleting an original record';
        END;
        $$ LANGUAGE plpgsql
    """)
    op.execute(f"DROP TRIGGER IF EXISTS {TRIGGER} ON corrections")
    op.execute(f"""
        CREATE TRIGGER {TRIGGER}
        BEFORE DELETE ON corrections
        FOR EACH ROW EXECUTE FUNCTION {FUNCTION}()
    """)
    op.execute(f"""
        CREATE OR REPLACE FUNCTION {TRUNCATE_FUNCTION}()
        RETURNS trigger AS $$
        BEGIN
            RAISE EXCEPTION
                'correction history is immutable; TRUNCATE is not permitted';
        END;
        $$ LANGUAGE plpgsql
    """)
    op.execute(f"DROP TRIGGER IF EXISTS {TRUNCATE_TRIGGER} ON corrections")
    op.execute(f"""
        CREATE TRIGGER {TRUNCATE_TRIGGER}
        BEFORE TRUNCATE ON corrections
        FOR EACH STATEMENT EXECUTE FUNCTION {TRUNCATE_FUNCTION}()
    """)


def downgrade() -> None:
    # Correction history must remain protected on downgrade.
    return
