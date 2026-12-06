"""Strengthen responsibility transfer source integrity and decline provenance.

Revision ID: 20261206_05_responsibility_transfer_integrity
Revises: 20261206_04_coverage_corr
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy import inspect

revision = "20261206_05_responsibility_transfer_integrity"
down_revision = "20261206_04_coverage_corr"
branch_labels = None
depends_on = None

TABLE = "caregiver_responsibility_transfers"


def upgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        raise RuntimeError("Responsibility transfer integrity requires PostgreSQL.")
    inspector = inspect(bind)
    if not inspector.has_table(TABLE):
        raise RuntimeError("caregiver_responsibility_transfers is missing; refusing partial upgrade.")

    columns = {column["name"] for column in inspector.get_columns(TABLE)}
    additions = (
        ("source_snapshot", sa.JSON(), None),
        ("source_fingerprint", sa.String(length=64), None),
        ("rejection_reason", sa.Text(), None),
        ("rejected_at", sa.DateTime(timezone=True), None),
        ("rejected_by_caregiver_id", sa.String(), None),
        ("stale_reason", sa.Text(), None),
        ("stale_at", sa.DateTime(timezone=True), None),
    )
    for name, column_type, foreign_key in additions:
        if name in columns:
            continue
        column = sa.Column(name, column_type, nullable=True)
        if foreign_key is not None:
            column.append_foreign_key(foreign_key)
        op.add_column(TABLE, column)

    foreign_keys = inspect(bind).get_foreign_keys(TABLE)
    if not any(
        fk.get("constrained_columns") == ["rejected_by_caregiver_id"]
        and fk.get("referred_table") == "caregivers"
        for fk in foreign_keys
    ):
        op.create_foreign_key(
            "fk_caregiver_responsibility_transfers_rejected_by",
            TABLE,
            "caregivers",
            ["rejected_by_caregiver_id"],
            ["id"],
            ondelete="SET NULL",
        )

    # The API serializes proposals by locking the source responsibility. Keep a
    # database-level invariant as the final guard against alternate writers.
    duplicates = bind.execute(sa.text(
        "SELECT person_id, source_responsibility_id, count(*) "
        "FROM caregiver_responsibility_transfers WHERE status = 'pending' "
        "GROUP BY person_id, source_responsibility_id HAVING count(*) > 1 LIMIT 1"
    )).first()
    if duplicates:
        raise RuntimeError(
            "Multiple pending responsibility transfers exist for one source responsibility; "
            "resolve the conflicting records explicitly before applying this migration."
        )

    indexes = {item["name"] for item in inspect(bind).get_indexes(TABLE)}
    index_name = "uq_pending_responsibility_transfer_source"
    if index_name not in indexes:
        op.create_index(
            index_name,
            TABLE,
            ["person_id", "source_responsibility_id"],
            unique=True,
            postgresql_where=sa.text("status = 'pending'"),
        )


def downgrade() -> None:
    raise RuntimeError(
        "Refusing to remove responsibility transfer snapshots, decline provenance, or pending-transfer uniqueness."
    )
