"""Widen SCAL audit identity columns for non-UUID legacy identifiers.

The SCAL audit record is intentionally not foreign-keyed to mutable caregiver
or person rows: it must preserve the identity labels associated with an
authorization decision even if the corresponding account is later erased.
Those identifiers therefore follow the application-wide String(255) contract,
not the 36-character UUID default used by most generated IDs.
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy import inspect

revision = "20261205_02_scal_audit_identity_width"
down_revision = "20261205_01_scal_policy"
branch_labels = None
depends_on = None

TABLE = "access_policy_decisions"


def upgrade():
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        raise RuntimeError("SCAL authorization audit persistence requires PostgreSQL.")
    inspector = inspect(bind)
    if not inspector.has_table(TABLE):
        raise RuntimeError(
            "SCAL authorization audit table is missing; refusing an incomplete upgrade."
        )
    columns = {column["name"]: column for column in inspector.get_columns(TABLE)}
    for name in ("person_id", "actor_caregiver_id"):
        if name not in columns:
            raise RuntimeError(f"SCAL authorization audit column {name} is missing.")
        current_type = columns[name]["type"]
        current_length = getattr(current_type, "length", None)
        if not isinstance(current_type, sa.String):
            raise RuntimeError(
                f"SCAL authorization audit column {name} has an unexpected type."
            )
        if current_length != 255:
            op.alter_column(
                TABLE,
                name,
                existing_type=current_type,
                type_=sa.String(255),
                existing_nullable=True,
            )


def downgrade():
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        raise RuntimeError("SCAL authorization audit persistence requires PostgreSQL.")
    inspector = inspect(bind)
    if not inspector.has_table(TABLE):
        return
    for name in ("person_id", "actor_caregiver_id"):
        oversized = bind.execute(
            sa.text(f"SELECT 1 FROM {TABLE} WHERE length({name}) > 36 LIMIT 1")
        ).first()
        if oversized:
            raise RuntimeError(
                f"Cannot narrow {TABLE}.{name}: audit identities exceed 36 characters."
            )
        op.alter_column(
            TABLE,
            name,
            existing_type=sa.String(255),
            type_=sa.String(36),
            existing_nullable=True,
        )
