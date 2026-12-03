"""Persist exact input snapshots for care significance assessments.

Revision ID: 20261203_04_sig_snap
Revises: 20261203_03_hist_sig_merge
"""
from alembic import op
import sqlalchemy as sa

revision = "20261203_04_sig_snap"
down_revision = "20261203_03_hist_sig_merge"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        raise RuntimeError("Care significance source snapshots require PostgreSQL.")
    inspector = sa.inspect(bind)
    if not inspector.has_table("significance_assessments"):
        raise RuntimeError("Required significance_assessments table is missing.")
    columns = {
        column["name"]
        for column in inspector.get_columns("significance_assessments")
    }
    # Some supported schema-reconciliation paths materialize the current ORM
    # shape before Alembic reaches this additive revision. Treat an existing
    # column as already satisfied; never issue a duplicate ALTER TABLE.
    if "source_snapshot" not in columns:
        op.add_column(
            "significance_assessments",
            sa.Column("source_snapshot", sa.JSON(), nullable=True),
        )


def downgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        raise RuntimeError("Care significance source snapshots require PostgreSQL.")
    inspector = sa.inspect(bind)
    if not inspector.has_table("significance_assessments"):
        return
    columns = {
        column["name"]
        for column in inspector.get_columns("significance_assessments")
    }
    if "source_snapshot" not in columns:
        return
    has_snapshots = bind.execute(
        sa.text(
            "SELECT 1 FROM significance_assessments "
            "WHERE source_snapshot IS NOT NULL LIMIT 1"
        )
    ).first()
    if has_snapshots:
        raise RuntimeError(
            "Cannot remove persisted significance source snapshots; export and reconcile them before downgrade."
        )
    op.drop_column("significance_assessments", "source_snapshot")
